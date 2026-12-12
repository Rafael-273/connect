from datetime import datetime, timezone
from decimal import Decimal
from unittest import TestCase

from website.processing_costs.operations import OPERATIONS
from website.processing_costs.pricing import Rate, estimate_attempt, select_rate


class ProcessingCostTests(TestCase):
    def setUp(self):
        self.at = datetime(2026, 9, 1, tzinfo=timezone.utc)
        self.fixed = Rate('render', '4c-8g', self.at, hourly_usd=Decimal('1.00'))
        self.flex = Rate('render', 'flex', self.at, cpu_hour_usd=Decimal('.20'),
                         memory_gb_hour_usd=Decimal('.05'),
                         minimum_usd=Decimal('.025') / Decimal(3600))

    def test_fixed_uses_duration_not_cpu_and_preserves_precision(self):
        estimate = estimate_attempt(self.fixed, elapsed_seconds=1800, cpu_seconds=7200)
        self.assertEqual(estimate.usd, Decimal('.5'))
        self.assertEqual(estimate.method, 'fixed_wall_seconds')
        self.assertIsNone(estimate_attempt(self.fixed, cpu_seconds=7200))

    def test_flex_requires_integral_memory_and_cpu(self):
        estimate = estimate_attempt(self.flex, cpu_seconds=Decimal('360'), memory_gb_seconds=Decimal('720'))
        self.assertEqual(estimate.usd, Decimal('.03'))
        self.assertIsNone(estimate_attempt(self.flex, cpu_seconds=360))
        self.assertEqual(estimate_attempt(self.flex, cpu_seconds=0, memory_gb_seconds=0).usd,
                         self.flex.minimum_usd)

    def test_invalid_or_float_measurements_are_not_costed(self):
        for value in (-1, float('nan'), 1.5, Decimal('Infinity')):
            self.assertIsNone(estimate_attempt(self.fixed, elapsed_seconds=value))

    def test_tariff_is_time_bounded_and_overlaps_are_rejected(self):
        self.assertIsNone(select_rate([self.fixed], 'render', '4c-8g', datetime(2026, 8, 31, tzinfo=timezone.utc)))
        self.assertIs(select_rate([self.fixed], 'render', '4c-8g', self.at), self.fixed)
        with self.assertRaises(ValueError):
            select_rate([self.fixed, self.fixed], 'render', '4c-8g', self.at)

    def test_dispatcher_operations_have_unambiguous_entity_types(self):
        self.assertEqual(OPERATIONS['take-analysis'].primary, 'project_block_media')
        self.assertEqual(OPERATIONS['timeline-thumbnail'].secondary, 'lease')
        self.assertEqual(OPERATIONS['timeline-review-proxy'].stage, 'timeline')
        self.assertEqual(OPERATIONS['premiere-export'].primary, 'project_export')


from django.db import IntegrityError, transaction
from django.test import TestCase as DjangoTestCase
from website.models.processing_costs import ProcessingAttempt, ProcessingRun


class ProcessingLedgerConstraintsTests(DjangoTestCase):
    def test_provider_run_and_attempt_are_unique_and_unknown_cost_stays_null(self):
        run = ProcessingRun.objects.create(provider='render', external_id='run-1', operation='project-run',
                                           stage='preprocessing', requested_at=datetime.now(timezone.utc))
        first = ProcessingAttempt.objects.create(run=run, number=0)
        self.assertIsNone(first.estimated_usd)
        self.assertIsNone(first.confirmed_usd)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProcessingRun.objects.create(provider='render', external_id='run-1', operation='project-run',
                                         stage='preprocessing', requested_at=datetime.now(timezone.utc))
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProcessingAttempt.objects.create(run=run, number=0)
        ProcessingAttempt.objects.create(run=run, number=1)

    def test_render_details_reconcile_retries_without_duplicates(self):
        from website.processing_costs.reconcile import apply_render_details
        run = ProcessingRun.objects.create(provider='render', external_id='run-2', operation='take-analysis',
                                           stage='source_media', requested_at=datetime.now(timezone.utc))
        payload = {'id': 'run-2', 'status': 'completed', 'rootTaskRunId': 'run-2', 'attempts': [
            {'attempt': 0, 'status': 'failed', 'startedAt': '2026-09-01T00:00:00Z',
             'completedAt': '2026-09-01T00:01:00Z', 'error': 'failed'},
            {'attempt': 1, 'status': 'completed', 'startedAt': '2026-09-01T00:02:00Z',
             'completedAt': '2026-09-01T00:04:00Z'},
        ]}
        apply_render_details(run.pk, payload)
        apply_render_details(run.pk, payload)
        run.refresh_from_db()
        self.assertEqual(run.attempts.count(), 2)
        self.assertEqual(run.status, 'completed')
        apply_render_details(run.pk, {**payload, 'status': 'running', 'attempts': []})
        run.refresh_from_db()
        self.assertEqual(run.status, 'completed')
        self.assertEqual(run.attempts.get(number=0).error_message, 'failed')
        self.assertTrue(all(item.estimated_usd is None for item in run.attempts.all()))
        with self.assertRaises(ValueError):
            apply_render_details(run.pk, {**payload, 'id': 'other'})

    def test_dispatch_registration_is_idempotent_and_keeps_unknown_project_unknown(self):
        from website.processing_costs.registry import register_render_run
        now = datetime.now(timezone.utc)
        first = register_render_run('run-3', 'project-preview', 987654321, None, now)
        again = register_render_run('run-3', 'project-preview', 987654321, None, now)
        self.assertEqual(first.pk, again.pk)
        self.assertIsNone(first.project_id)
        self.assertIsNone(first.media_id)
        self.assertEqual(first.stage, 'source_media')

    def test_registration_failure_never_sends_remote_work(self):
        from unittest.mock import patch
        from django.test import override_settings
        from website.external_media.render_workflow import enqueue_video_work
        with override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='test',
                               RENDER_WORKFLOW_TASK='app/task', RENDER_DISPATCH_ENCRYPTION_KEY='test-key'), \
             patch('website.processing_costs.dispatch.register_render_run', side_effect=RuntimeError('offline')), \
             patch('website.processing_costs.dispatch.requests.post') as post:
            with self.assertRaises(RuntimeError):
                enqueue_video_work('project-preview', 987654)
            post.assert_not_called()

    def test_cost_tab_requires_full_admin_and_keeps_unknown_cost_visible(self):
        from website.models import User
        from django.urls import reverse
        admin = User.objects.create_user(email='cost-admin@example.com', password='x', user_type='admin')
        limited = User.objects.create_user(email='cost-limited@example.com', password='x', user_type='events')
        run = ProcessingRun.objects.create(provider='render', external_id='visible-run', operation='project-run',
                                           stage='preprocessing', requested_at=datetime.now(timezone.utc))
        ProcessingAttempt.objects.create(run=run, number=0)
        url = reverse('admin_external_media_costs')
        self.client.force_login(limited)
        self.assertNotEqual(self.client.get(url).status_code, 200)
        self.client.force_login(admin)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Custos e Processamento')
        self.assertContains(response, 'visible-run')
        self.assertContains(response, 'Indisponível')
        for tab in ('admin_external_media_templates', 'admin_external_media_glossary'):
            self.assertContains(self.client.get(reverse(tab)), url)

    def test_sync_render_retries_is_idempotent_and_prices_each_attempt(self):
        from datetime import timedelta
        from types import SimpleNamespace
        from unittest.mock import Mock
        from django.test import override_settings
        from website.models.processing_costs import ProcessingRate
        from website.processing_costs.sync import sync_one
        now = datetime(2026, 9, 1, tzinfo=timezone.utc)
        ProcessingRate.objects.create(provider='render', plan='4c-8g', effective_from=now,
                                      fixed_hour_usd=Decimal('1'), source='https://render.com/docs/workflows-limits')
        run = ProcessingRun.objects.create(provider='render', external_id='run-sync', operation='project-run',
                                           stage='preprocessing', requested_at=now, compute_plan='4c-8g')
        payload = {'id': 'run-sync', 'status': 'completed', 'attempts': [
            {'attempt': 0, 'status': 'failed', 'startedAt': '2026-09-01T00:00:00Z', 'completedAt': '2026-09-01T00:30:00Z'},
            {'attempt': 1, 'status': 'completed', 'startedAt': '2026-09-01T00:31:00Z', 'completedAt': '2026-09-01T00:46:00Z'}]}
        response = Mock(status_code=200, headers={})
        response.json.return_value = payload
        session = Mock()
        session.get.return_value = response
        with override_settings(RENDER_API_KEY='secret'):
            self.assertEqual(sync_one(run, session=session), 'ok')
            run.refresh_from_db()
            self.assertEqual(sync_one(run, session=session, force=True), 'ok')
        self.assertEqual(run.attempts.count(), 2)
        self.assertEqual(run.attempts.get(number=0).estimated_usd, Decimal('.5'))
        self.assertEqual(run.attempts.get(number=1).estimated_usd, Decimal('.25'))
        self.assertIsNone(run.attempts.get(number=0).confirmed_usd)

    def test_sync_rate_limit_records_backoff_and_never_stores_secret(self):
        from unittest.mock import Mock
        from django.test import override_settings
        from website.processing_costs.sync import sync_one
        from django.utils import timezone
        run = ProcessingRun.objects.create(provider='render', external_id='limited', operation='project-run',
                                           stage='preprocessing', requested_at=timezone.now())
        session = Mock()
        session.get.return_value = Mock(status_code=429, headers={'Retry-After':'120'})
        with override_settings(RENDER_API_KEY='secret'):
            self.assertEqual(sync_one(run, session=session), 'error')
        run.refresh_from_db()
        self.assertEqual(run.sync_error, 'Render HTTP 429')
        self.assertEqual(run.sync_failures, 1)
        self.assertGreater((run.next_sync_at-timezone.now()).total_seconds(), 110)
        self.assertNotIn('secret', run.sync_error)

    def test_project_cost_view_restricts_access(self):
        from django.urls import reverse
        from website.models import User
        url = reverse('admin_external_media_costs_project', args=[12345])
        user = User.objects.create_user(email='no-costs@example.com', password='x', user_type='events')
        self.client.force_login(user)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_history_is_idempotent_and_unknown_child_stays_unassigned(self):
        from unittest.mock import Mock
        from django.test import override_settings
        from website.processing_costs.history import import_history
        from website.models.processing_costs import ProcessingImportCheckpoint
        entries = [{'taskRun': {'id':'child', 'startedAt':'2026-09-01T00:00:00Z'}, 'cursor':'cursor-1'}]
        detail = {'id':'child', 'status':'canceled', 'rootTaskRunId':'parent', 'parentTaskRunId':'parent',
                  'attempts':[{'attempt':0, 'status':'canceled', 'startedAt':'2026-09-01T00:00:00Z'}]}
        listing = Mock(status_code=200); listing.json.return_value = entries
        item = Mock(status_code=200); item.json.return_value = detail
        session = Mock(); session.get.side_effect = [listing, item, listing, item]
        with override_settings(RENDER_API_KEY='secret'):
            import_history(checkpoint_name='audit', workflow_id='workflow', session=session)
            ProcessingImportCheckpoint.objects.filter(name='audit').update(completed=False, cursor='')
            import_history(checkpoint_name='audit', workflow_id='workflow', session=session)
        run = ProcessingRun.objects.get(external_id='child')
        self.assertIsNone(run.project_id)
        self.assertEqual(run.parent_external_id, 'parent')
        self.assertEqual(run.status, 'canceled')
        self.assertIsNone(run.requested_at)
        self.assertEqual(run.attempts.count(), 1)
        self.assertEqual(ProcessingRun.objects.filter(external_id='child').count(), 1)

    def test_history_does_not_advance_cursor_on_interrupted_page_or_429(self):
        from unittest.mock import Mock
        from django.test import override_settings
        from website.processing_costs.history import import_history, HistoryImportError
        from website.models.processing_costs import ProcessingImportCheckpoint
        listing = Mock(status_code=200); listing.json.return_value = [{'taskRun':{'id':'one'}, 'cursor':'next'}]
        denied = Mock(status_code=429, headers={})
        session = Mock(); session.get.side_effect = [listing, denied]
        with override_settings(RENDER_API_KEY='secret'):
            with self.assertRaises(HistoryImportError):
                import_history(checkpoint_name='interrupted', workflow_id='workflow', session=session)
        checkpoint = ProcessingImportCheckpoint.objects.get(name='interrupted')
        self.assertEqual(checkpoint.cursor, '')
        self.assertEqual(checkpoint.last_error, 'Render HTTP 429')
        self.assertFalse(checkpoint.completed)

    def test_official_invoice_requires_admin_and_has_unique_reference(self):
        from website.models import User
        from website.models.processing_costs import ProcessingInvoice
        from django.urls import reverse
        user = User.objects.create_user(email='invoice@example.com', password='x', user_type='admin')
        self.client.force_login(user)
        payload = {'reference':'invoice-1', 'source':'Painel Render', 'period_start':'2026-09-01',
                   'period_end':'2026-09-30', 'amount_usd':'100.123456'}
        url = reverse('admin_external_media_costs_invoice')
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(ProcessingInvoice.objects.count(), 1)
        self.assertEqual(ProcessingInvoice.objects.get().amount_usd, Decimal('100.123456'))

    def test_history_resumes_at_last_complete_page(self):
        from unittest.mock import Mock
        from django.test import override_settings
        from website.processing_costs.history import import_history
        from website.models.processing_costs import ProcessingImportCheckpoint
        items = [{'taskRun': {'id': f'run-{i}'}, 'cursor': f'c-{i}'} for i in range(100)]
        page = Mock(status_code=200); page.json.return_value = items
        session = Mock()
        def get(url, **kwargs):
            if url.endswith('/task-runs'):
                return page
            remote_id = url.rsplit('/', 1)[-1]
            response = Mock(status_code=200)
            response.json.return_value = {'id': remote_id, 'status':'completed', 'attempts':[]}
            return response
        session.get.side_effect = get
        with override_settings(RENDER_API_KEY='secret'):
            result = import_history(checkpoint_name='full-page', workflow_id='workflow', session=session)
            self.assertFalse(result['completed'])
            self.assertEqual(ProcessingImportCheckpoint.objects.get(name='full-page').cursor, 'c-99')
            page.json.return_value = []
            result = import_history(checkpoint_name='full-page', workflow_id='workflow', session=session)
        self.assertTrue(result['completed'])
        self.assertEqual(session.get.call_args.kwargs['params']['cursor'], 'c-99')
        self.assertEqual(ProcessingRun.objects.filter(operation='unidentified').count(), 100)
