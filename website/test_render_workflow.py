import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call as unittest_call, patch

from django.test import TransactionTestCase, override_settings

from website.external_media.render_workflow import RenderWorkflowError, enqueue_project


@override_settings(RENDER_DISPATCH_ENCRYPTION_KEY="test-key")
class RenderWorkflowDispatchTests(TransactionTestCase):
    @override_settings(RENDER_WORKFLOW_ENABLED=False)
    def test_disabled_integration_does_not_start_remote_task(self):
        with self.assertRaises(RenderWorkflowError):
            enqueue_project(17, 'run')

    @override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=False)
    def test_remote_worker_requires_shared_s3_storage(self):
        with self.assertRaisesRegex(RenderWorkflowError, 'USE_S3=TRUE'):
            enqueue_project(17, 'run')

    @override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='rnd_test',
                       RENDER_WORKFLOW_TASK='connect-video/process_video_work')
    def test_starts_render_task_with_project_and_operation(self):
        with patch('website.processing_costs.dispatch.requests.post', return_value=Mock(status_code=202, json=Mock(return_value={'id': 'run-123'}))) as post:
            self.assertEqual(enqueue_project(17, 'render'), 'run-123')
        payload = post.call_args.kwargs['json']
        self.assertEqual(payload['task'], 'connect-video/process_video_work')
        self.assertEqual(payload['input'][:3], ['project-render', 17, None])
        self.assertTrue(payload['input'][3])
        self.assertTrue(payload['idempotencyKey'])

    @override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='rnd_test',
                       RENDER_WORKFLOW_TASK='connect-video/process_video_work')
    def test_source_analysis_uses_its_own_render_retry_budget(self):
        from website.external_media.render_workflow import enqueue_video_work
        with patch('website.processing_costs.dispatch.requests.post', return_value=Mock(status_code=202, json=Mock(return_value={'id': 'run-123'}))) as post:
            enqueue_video_work('take-analysis', 17)
        self.assertEqual(post.call_args.kwargs['json']['task'], 'connect-video/process_take_analysis')

    @override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='rnd_test',
                       RENDER_WORKFLOW_TASK='connect-video/process_video_work')
    def test_preview_caches_dispatch_to_render_with_original_lease(self):
        from website.external_media.preview_artifacts import PreviewArtifactService
        from website.external_media.thumbnails import TimelineThumbnailService
        from website.external_media.preview import TimelineRevisionService
        immediate_thread = lambda target, **kwargs: SimpleNamespace(start=target)
        response = Mock(status_code=202, json=Mock(side_effect=[{'id': 'one'}, {'id': 'two'}]))
        with patch('website.processing_costs.dispatch.requests.post', return_value=response) as post, \
                patch('website.external_media.preview_artifacts.Thread', side_effect=immediate_thread), \
                patch('website.external_media.thumbnails.Thread', side_effect=immediate_thread), \
                patch('website.external_media.tasks.create_timeline_review_proxy.apply_async') as proxy_celery:
            PreviewArtifactService.enqueue(7, 'artifact-token')
            TimelineThumbnailService.enqueue(8, 'thumbnail-token')
            TimelineRevisionService._enqueue_timeline_review_proxy(9, 10)
        self.assertEqual([c.kwargs['json']['input'][:3] for c in post.call_args_list], [
            ['preview-artifact', 7, 'artifact-token'], ['timeline-thumbnail', 8, 'thumbnail-token']])
        proxy_celery.assert_not_called()

    @override_settings(RENDER_WORKFLOW_ENABLED=False)
    def test_preview_caches_do_not_fallback_to_celery(self):
        from website.external_media.preview_artifacts import PreviewArtifactService
        from website.external_media.thumbnails import TimelineThumbnailService
        with patch('website.external_media.tasks.create_preview_artifact.apply_async') as artifact_celery, \
             patch('website.external_media.tasks.create_timeline_thumbnail.apply_async') as thumbnail_celery:
            with self.assertRaises(RenderWorkflowError):
                PreviewArtifactService.enqueue(7, 'artifact-token')
            with self.assertRaises(RenderWorkflowError):
                TimelineThumbnailService.enqueue(8, 'thumbnail-token')
        artifact_celery.assert_not_called()
        thumbnail_celery.assert_not_called()

    @override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='rnd_test',
                       RENDER_WORKFLOW_TASK='connect-video/process_video_work')
    def test_preview_operations_require_a_lease(self):
        from website.external_media.render_workflow import enqueue_video_work
        for operation in ('preview-artifact', 'timeline-thumbnail'):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                enqueue_video_work(operation, 7)

    @override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='test',
                       RENDER_WORKFLOW_TASK='connect-video/process_video_work')
    def test_old_continuous_proxy_dispatch_and_queued_task_are_disabled(self):
        from website.external_media.render_workflow import enqueue_video_work
        from website.external_media.tasks import create_timeline_review_proxy
        with patch('website.external_media.preview.ProjectProxyService.build_timeline_review_proxy') as build:
            result = create_timeline_review_proxy.run(9, 10)
        self.assertEqual(result['status'], 'SKIPPED')
        build.assert_not_called()
        self.assertIsNone(enqueue_video_work('timeline-review-proxy', 9, 10))

    @override_settings(USE_S3=True)
    def test_render_executes_preview_tasks_with_lease(self):
        import importlib.util
        from pathlib import Path
        sdk = ModuleType('render_sdk')
        sdk.Retry = Mock()
        sdk.Workflows = lambda: SimpleNamespace(task=lambda **kwargs: lambda fn: fn)
        spec = importlib.util.spec_from_file_location('test_render_workflow_entry', Path(__file__).resolve().parent.parent / 'render_workflow.py')
        entry = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'render_sdk': sdk}):
            spec.loader.exec_module(entry)
        for operation, task in [('preview-artifact', entry.create_preview_artifact), ('timeline-thumbnail', entry.create_timeline_thumbnail)]:
            with self.subTest(operation=operation), patch.object(task, 'run') as run:
                entry._process_video_work(operation, 7, 'lease-token')
                run.assert_called_once_with(7, 'lease-token')
        with patch.object(entry.create_timeline_review_proxy, 'run') as run:
            entry._process_video_work('timeline-review-proxy', 9, 10)
            run.assert_called_once_with(9, 10)
