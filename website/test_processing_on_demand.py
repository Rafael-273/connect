from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from website.models.processing_costs import ProcessingRun
from website.processing_costs.on_demand import recover_one, recover_media_status
from website.test_editor_persistence import EditorFixture


@override_settings(RENDER_WORKFLOW_ENABLED=True, RENDER_API_KEY='test')
class ContextualRecoveryTests(EditorFixture, TestCase):
    def test_no_pending_operation_never_contacts_provider(self):
        with patch('website.processing_costs.on_demand.dispatch_intent') as dispatch, \
             patch('website.processing_costs.on_demand.sync_one') as sync:
            self.assertEqual(recover_media_status(project_id=self.project.pk, operation='project-preview', primary_id=123), 'unavailable')
        dispatch.assert_not_called()
        sync.assert_not_called()

    def test_scope_excludes_other_projects(self):
        run = ProcessingRun.objects.create(provider='render', operation='project-preview', stage='source_media',
            primary_id='123', dispatch_status='pending')
        with patch('website.processing_costs.on_demand.dispatch_intent') as dispatch:
            self.assertEqual(recover_one(project_id=self.project.pk, run_id=run.pk), 'unavailable')
        dispatch.assert_not_called()

    def test_confirmed_run_polled_once_without_dispatch(self):
        run = ProcessingRun.objects.create(provider='render', operation='project-preview', stage='source_media',
            project=self.project, external_id='run-test', status='running', dispatch_status='confirmed')
        with patch('website.processing_costs.on_demand.sync_one', return_value='ok') as sync, \
             patch('website.processing_costs.on_demand.dispatch_intent') as dispatch:
            self.assertEqual(recover_one(project_id=self.project.pk, run_id=run.pk), 'ok')
            self.assertEqual(recover_one(project_id=self.project.pk, run_id=run.pk), 'throttled')
        sync.assert_called_once()
        dispatch.assert_not_called()

    def test_pending_uses_existing_intent(self):
        run = ProcessingRun.objects.create(provider='render', operation='project-preview', stage='source_media',
            project=self.project, dispatch_status='uncertain', dispatch_first_sent_at=timezone.now()-timedelta(minutes=1))
        with patch('website.processing_costs.on_demand.dispatch_intent') as dispatch:
            recover_one(project_id=self.project.pk, run_id=run.pk)
        dispatch.assert_called_once_with(run.pk)

    def _queued_project(self):
        self.project.status = self.project.Status.PENDING
        self.project.progress = 2
        self.project.started_at = None
        self.project.stage_started_at = timezone.now() - timedelta(minutes=5)
        self.project.save(update_fields=['status', 'progress', 'started_at', 'stage_started_at'])
        return reverse('external_media_project_status', args=[self.project.public_id])

    def test_terminal_project_run_releases_the_project_from_two_percent(self):
        url = self._queued_project()
        ProcessingRun.objects.create(provider='render', operation='project-run', stage='project_processing',
            primary_id=str(self.project.pk), project=self.project, external_id='run-failed',
            status='failed', dispatch_status='confirmed')
        with patch('website.processing_costs.on_demand.dispatch_intent') as dispatch:
            status = self.client.get(url).json()
        self.assertEqual(status['status'], self.project.Status.ERROR)
        self.assertIn('terminou antes de iniciar', status['error'])
        dispatch.assert_not_called()

    def test_missing_submission_releases_the_project_from_two_percent(self):
        status = self.client.get(self._queued_project()).json()
        self.assertEqual(status['status'], self.project.Status.ERROR)
        self.assertIn('Nenhuma execução foi registrada', status['error'])

    def test_old_confirmed_execution_is_checked_without_resending_it(self):
        url = self._queued_project()
        run = ProcessingRun.objects.create(provider='render', operation='project-run', stage='project_processing',
            primary_id=str(self.project.pk), project=self.project, external_id='run-old',
            status='running', dispatch_status='confirmed')
        ProcessingRun.objects.filter(pk=run.pk).update(created_at=self.project.stage_started_at - timedelta(minutes=5))

        def finish(previous):
            ProcessingRun.objects.filter(pk=previous.pk).update(status='succeeded')
            return 'ok'

        with patch('website.processing_costs.on_demand.sync_one', side_effect=finish) as sync, \
             patch('website.processing_costs.on_demand.dispatch_intent') as dispatch:
            status = self.client.get(url).json()
        sync.assert_called_once()
        dispatch.assert_not_called()
        self.assertEqual(status['status'], self.project.Status.ERROR)

    def test_uncertain_current_project_run_retries_only_the_existing_intent(self):
        url = self._queued_project()
        run = ProcessingRun.objects.create(provider='render', operation='project-run', stage='project_processing',
            primary_id=str(self.project.pk), project=self.project, dispatch_status='uncertain')
        with patch('website.processing_costs.on_demand.dispatch_intent') as dispatch:
            status = self.client.get(url).json()
        self.assertEqual(status['status'], self.project.Status.PENDING)
        dispatch.assert_called_once_with(run.pk)


from django.test import TransactionTestCase
from website.test_editor_persistence import EditorFixture

@override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='test',
                   RENDER_WORKFLOW_TASK='video/process', RENDER_DISPATCH_ENCRYPTION_KEY='test-key')
class PremiereConcurrencyTests(EditorFixture, TransactionTestCase):
    def test_concurrent_export_requests_create_one_intent(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connection, close_old_connections
        from django.test import RequestFactory
        from website.views.external_media import ExternalMediaProjectPremiereExportView
        from website.models.external_media import ExternalMediaProjectExport
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL row locks required')
        self.project.status = self.project.Status.FINISHED
        self.project.save(update_fields=['status'])
        barrier = Barrier(2)
        def post(_):
            close_old_connections()
            request = RequestFactory().post('/')
            barrier.wait(timeout=10)
            view = ExternalMediaProjectPremiereExportView()
            view.member = self.member
            from django.contrib.messages.storage.fallback import FallbackStorage
            request.session = self.client.session
            request._messages = FallbackStorage(request)
            response = view.post(request, self.project.public_id)
            close_old_connections()
            return response.status_code
        with patch('website.processing_costs.dispatch.dispatch_intent') as dispatch:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(post, range(2)))
        self.assertEqual(results, [302, 302])
        self.assertEqual(ExternalMediaProjectExport.objects.filter(project=self.project).count(), 1)
        self.assertEqual(ProcessingRun.objects.filter(project=self.project, operation='premiere-export').count(), 1)
        dispatch.assert_called_once()
